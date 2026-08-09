# 🔍 AI-Powered Campus Lost & Found System

An intelligent web-based Lost & Found platform designed for campus environments. 
The system combines centralized item management, administrator verification, 
semantic similarity, contextual matching, image similarity, explainable AI 
recommendations, and human-in-the-loop decision making.

## 📌 Project Overview

Traditional campus Lost & Found processes rely heavily on manual reporting,
searching and verification. This system provides a centralized platform where
users can report lost or found items and administrators can verify submissions
and review AI-generated match recommendations.

The AI system does not automatically declare a match. It only recommends
potential matches to an administrator, who makes the final decision.

## ✨ Key Features

### User Features

- User registration and login
- Report lost items
- Report found items
- Image upload
- Browse verified items
- Search and filter items
- View personal reported items
- Contact support
- Email notification after confirmed matching

### Administrator Features

- Secure administrator authentication
- Dashboard with system statistics
- Review reported items
- Verify or reject submissions
- View AI-generated match recommendations
- View similarity components
- View explanations for AI recommendations
- Confirm valid matches
- Reject incorrect AI recommendations
- Record administrator feedback
- Trigger email notifications to involved users

## 🤖 AI Matching System

The system uses a multi-factor matching approach.

Potential matches are generated using:

1. Item-name similarity
2. Semantic similarity using `all-MiniLM-L6-v2`
3. Category similarity
4. Location similarity
5. Color similarity
6. Image perceptual similarity

### Matching Weights

| Feature | Weight |
|---|---:|
| Item Name | 20% |
| Semantic Similarity | 40% |
| Category | 15% |
| Location | 10% |
| Color | 10% |
| Image Similarity | 5% |
| **Total** | **100%** |

Only opposite item types are compared:

```text
Lost → Found
Found → Lost
